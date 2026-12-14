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
from tempfile import NamedTemporaryFile
from urllib.parse import unquote, urlparse

from . import core, safety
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
    try:
        u = urlparse(value)
        if (u.scheme not in ("http", "https", "socks5", "socks4") or not u.hostname
                or not u.port or u.path not in ("", "/") or u.params or u.query or u.fragment
                or u.netloc.count("@") > 1 or ("@" in u.netloc and not u.username)
                or "\\" in value or any(c.isspace() or ord(c) < 32 for c in value)):
            return None
        host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
        out = {"server": f"{u.scheme}://{host}:{u.port}"}
        if u.username:
            out["username"], out["password"] = unquote(u.username), unquote(u.password or "")
        return out
    except ValueError:
        return None


def checked_proxy(value: str) -> dict | None:
    config = parse_proxy(value)
    if value and not config:
        raise BrowserError("Invalid account proxy. Review the saved address.")
    return config


def launch_args() -> dict:
    args = {
        "headless": not env.browser_headful,
        "args": ["--no-sandbox", "--disable-dev-shm-usage"],
    }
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


def open_context(pw, account):
    """Open the account's isolated browser profile for one operation at a time."""
    lock = _profile_locks.setdefault(int(account.id), threading.Lock())
    if not lock.acquire(timeout=600):
        raise BrowserError("the account's browser is busy")
    ctx = None
    try:
        ctx = pw.chromium.launch_persistent_context(
            str(profile_dir(account.id)), proxy=checked_proxy(safety.active_proxy(account)),
            viewport=VIEWPORT, accept_downloads=False, **launch_args())
        state = session_file(account.id)
        if state.exists():
            try:
                cookies = json.loads(state.read_text()).get("cookies") or []
                if cookies:
                    ctx.add_cookies(cookies)
            except (ValueError, OSError):
                pass
        ctx.set_default_timeout(30000)
        return _Profile(ctx, lock), ctx
    except Exception as e:  # noqa: BLE001 — release the profile even if setup fails
        if ctx is not None:
            _Profile(ctx, lock).close()
        else:
            lock.release()
        raise BrowserError(f"browser did not start ({type(e).__name__})") from e

def has_session(account_id: int) -> bool:
    return session_file(account_id).exists()


def signed_in(platform: str, cookies: list[dict]) -> bool:
    names = {c.get("name") for c in cookies
             if on_platform(c.get("domain") or "", platform) and c.get("value")
             and (c.get("expires", -1) <= 0 or c["expires"] > time.time())}
    if platform == "tiktok":
        return "sessionid" in names or "sessionid_ss" in names
    if platform == "youtube":
        return bool(names & {"SID", "__Secure-1PSID", "__Secure-3PSID", "LOGIN_INFO"})
    return False


def platform_domain(platform: str) -> str:
    return {"tiktok": "tiktok.com", "youtube": "youtube.com"}.get(platform, "")


def on_platform(host: str, platform: str) -> bool:
    domain = platform_domain(platform)
    host = host.lower().strip(".")
    return bool(domain and (host == domain or host.endswith("." + domain)))


def save_cookies(account_id: int, cookies: list[dict]) -> None:
    path = session_file(account_id)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        pending = Path(tmp.name)
        try:
            json.dump({"cookies": cookies, "origins": []}, tmp)
            tmp.flush()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def refresh_cookies(account, ctx) -> None:
    cookies = [c for c in ctx.cookies() if on_platform(c.get("domain") or "", account.platform)]
    if signed_in(account.platform, cookies):
        save_cookies(account.id, cookies)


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
    own = [c for c in cookies if on_platform(c["domain"], account.platform)]
    if not own:
        raise BrowserError(f"the file has no cookies for {domain}")
    if not signed_in(account.platform, own):
        raise BrowserError(f"the cookies are not signed in to {domain}")
    save_cookies(account.id, own)
    return len(own)


# ------------------------------------------------------------------ remote sign-in
class RemoteSession:
    """One browser shown in the mini app. Commands run on its own thread."""

    def __init__(self, account_id: int, platform: str, proxy: str, user_id: int):
        self.id = secrets.token_urlsafe(12)
        self.account_id = account_id
        self.platform = platform
        self.proxy = proxy
        self.user_id = user_id
        self.q: queue.Queue = queue.Queue(maxsize=8)
        self.expires_at = time.monotonic() + SESSION_IDLE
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
        box: queue.Queue = queue.Queue()
        try:
            self.q.put_nowait((cmd, kw, box))
        except queue.Full as e:
            raise BrowserError("the browser is busy") from e
        try:
            ok, value = box.get(timeout=timeout)
        except queue.Empty as e:
            raise BrowserError("the browser is not answering") from e
        if not ok:
            raise BrowserError(value)
        return value

    # the browser thread ----------------------------------------------------
    def _run(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.error = "playwright is not installed"
            self.closed = True
            self.ready.set()
            return
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(**launch_args())
                try:
                    ctx = browser.new_context(viewport=LOGIN_VIEWPORT, proxy=checked_proxy(self.proxy),
                                              accept_downloads=False)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    try:
                        page.goto(LOGIN_URLS.get(self.platform, "about:blank"),
                                  wait_until="domcontentloaded", timeout=45000)
                    except Exception as e:  # noqa: BLE001 — the page may still be usable
                        core.log.warning("login page: %s", type(e).__name__)
                    self.ready.set()
                    last_check = 0.0
                    while not self.closed:
                        if time.monotonic() >= self.expires_at:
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
                                    self._save_if_signed_in(ctx, page)
                                except Exception as e:  # noqa: BLE001 — the loop must not die
                                    core.log.debug("auto-save check failed: %s", type(e).__name__)
                            continue
                        try:
                            page = self._pick_page(ctx, page)
                            box.put((True, self._do(ctx, page, cmd, kw)))
                        except Exception as e:  # noqa: BLE001
                            box.put((False, str(e) if isinstance(e, BrowserError)
                                     else "the browser command failed"))
                        if self.closed:          # finish or cancel went through
                            break
                finally:
                    browser.close()
        except Exception as e:  # noqa: BLE001
            self.error = "the sign-in browser could not start"
            core.log.warning("remote browser: %s", type(e).__name__)
        finally:
            self.closed = True
            self.ready.set()
            with _lock:
                _sessions.pop(self.id, None)

    @staticmethod
    def _pick_page(ctx, page):
        """Sign-in popups (Google, Apple) open new tabs: show the newest one."""
        pages = [p for p in ctx.pages if not p.is_closed()]
        return pages[-1] if pages else page

    def _save_if_signed_in(self, ctx, page) -> bool:
        if self.auto_saved:
            return True
        if not on_platform(urlparse(page.url).hostname or "", self.platform):
            return False
        cookies = [c for c in ctx.cookies() if on_platform(c.get("domain") or "", self.platform)]
        if not signed_in(self.platform, cookies):
            return False
        lock = _profile_locks.setdefault(self.account_id, threading.Lock())
        if not lock.acquire(blocking=False):
            return False
        try:
            if self.closed:
                return False
            save_cookies(self.account_id, cookies)
            folder = env.data_dir / "profiles" / str(self.account_id)
            # Clear the previous account's local state only once the replacement is saved.
            if folder.exists():
                shutil.rmtree(folder)
        finally:
            lock.release()
        self.auto_saved = True
        return True

    def _do(self, ctx, page, cmd: str, kw: dict):
        if cmd == "frame":
            self.frame = page.screenshot(type="jpeg", quality=60, timeout=8000)
            self.url = urlparse(page.url).hostname or ""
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
            page.keyboard.insert_text(str(kw.get("text", ""))[:500])
            return True
        if cmd == "key":
            key = str(kw.get("key", ""))
            if key not in ("Enter", "Backspace", "Tab", "Escape", "ArrowDown", "ArrowUp",
                           "ArrowLeft", "ArrowRight", "Delete"):
                raise BrowserError("unsupported key")
            page.keyboard.press(key)
            return True
        if cmd == "goto":
            raise BrowserError("use the sign-in page")
        if cmd == "back":
            page.go_back()
            return True
        if cmd == "status":
            saved = self._save_if_signed_in(ctx, page)
            return {"signed_in": saved, "auto_saved": saved}
        if cmd == "finish":
            if not self._save_if_signed_in(ctx, page):
                raise BrowserError("not signed in yet")
            self.closed = True
            return True
        if cmd == "cancel":
            self.closed = True
            return True
        raise BrowserError("unknown command")


_sessions: dict[str, RemoteSession] = {}
_lock = threading.Lock()


def start_login(account, user_id: int = 0) -> RemoteSession:
    with _lock:
        for active in _sessions.values():
            if active.closed:
                continue
            if (active.user_id, active.account_id) == (user_id, account.id):
                s = active
                break
            raise BrowserError("another sign-in window is already open")
        else:
            s = RemoteSession(account.id, account.platform, safety.active_proxy(account), user_id)
            _sessions[s.id] = s
            s.thread.start()
    if not s.ready.wait(55) or s.closed:
        s.closed = True
        raise BrowserError(s.error or "the sign-in browser is not ready")
    return s


def get_login(sid: str, user_id: int) -> RemoteSession:
    s = _sessions.get(sid)
    if s is None or s.closed or s.user_id != user_id:
        raise BrowserError("the sign-in window is closed — start again")
    return s


def login_in_progress(account_id: int) -> bool:
    with _lock:
        return any(s.account_id == account_id and not s.closed for s in _sessions.values())
